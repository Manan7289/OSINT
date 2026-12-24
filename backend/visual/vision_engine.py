"""backend/visual/vision_engine.py - OpenCV YuNet Face Detection, Blur Redaction & Quality Gate.

YuNet face detection, Laplacian variance sharpness scoring, bystander face blurring
(on by default; Gaussian blur plus pixelation) and SFace 128-D face embeddings.
"""

from __future__ import annotations

import base64
import io
import logging
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image, UnidentifiedImageError

logger = logging.getLogger(__name__)

MODELS_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "models"
YUNET_PATH = MODELS_DIR / "face_detection_yunet_2023mar.onnx"
SFACE_PATH = MODELS_DIR / "face_recognition_sface_2021dec.onnx"


MAX_IMAGE_PIXELS = 40_000_000


def decode_image(image_bytes: bytes) -> np.ndarray:
    """Decodes an image to BGR. Checks the declared size first, so a small file cannot expand to gigabytes."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as header:
            width, height = header.size
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, SyntaxError) as e:
        raise ValueError("The file is not a readable image.") from e
    if width * height > MAX_IMAGE_PIXELS:
        raise ValueError(f"Image is too large ({width}x{height}; limit {MAX_IMAGE_PIXELS // 1_000_000} megapixels).")
    img = cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("The image format is not supported.")
    return img


def _overlap(a: List[float], b: List[float]) -> float:
    """Intersection over union of two [x, y, width, height] boxes."""
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    return (w * h) / (a[2] * a[3] + b[2] * b[3] - w * h)


class VisionEngine:
    """Privacy-preserving computer vision engine."""

    def __init__(self) -> None:
        self.yunet_model_path = YUNET_PATH
        self.sface_model_path = SFACE_PATH
        self._sface_recognizer = None
        self._sface_lock = threading.Lock()

    def analyze_image(
        self,
        image_bytes: bytes,
        blur_bystanders: bool = True,
        min_confidence: float = 0.75,
    ) -> Dict[str, Any]:
        """Detects faces, evaluates Laplacian sharpness, applies bystander blurring, and returns report."""
        img = decode_image(image_bytes)

        height, width = img.shape[:2]

        # 1. Image Quality Assessment (Laplacian Variance Sharpness)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        laplacian_val = cv2.Laplacian(gray, cv2.CV_64F).var()
        laplacian_sharpness = round(float(laplacian_val), 2)

        if laplacian_sharpness < 40.0:
            quality_grade = "POOR_BLURRY"
        elif laplacian_sharpness < 120.0:
            quality_grade = "MODERATE"
        else:
            quality_grade = "HIGH_SHARPNESS"

        # 2. Face Detection
        faces, detector_mode = self._detect_faces_raw(img, min_confidence=min_confidence)

        # 3. Quality Gate per face
        face_records: List[Dict[str, Any]] = []
        redacted_img = img.copy()

        for idx, f in enumerate(faces):
            x, y, w, h = f["bbox"]
            conf = f["confidence"]
            # Ensure within image bounds
            x1 = max(0, int(x))
            y1 = max(0, int(y))
            x2 = min(width, int(x + w))
            y2 = min(height, int(y + h))
            crop_w = max(1, x2 - x1)
            crop_h = max(1, y2 - y1)

            # Measure face crop sharpness
            face_roi_gray = gray[y1:y2, x1:x2]
            face_sharpness = float(cv2.Laplacian(face_roi_gray, cv2.CV_64F).var()) if face_roi_gray.size > 0 else 0.0

            # Quality gate: min 48x48 px and laplacian >= 40.0
            passed_gate = (crop_w >= 48 and crop_h >= 48 and face_sharpness >= 40.0 and laplacian_sharpness >= 40.0)

            rec = {
                "face_id": idx + 1,
                "bbox": [x1, y1, crop_w, crop_h],
                "confidence": round(float(conf), 3),
                "resolution": (crop_w, crop_h),
                "face_sharpness": round(face_sharpness, 2),
                "verification_allowed": passed_gate,
                "quality_warning": (
                    None if passed_gate
                    else "LOW_QUALITY_IMAGE_WARNING: Face crop lacks sufficient resolution (<48px) or sharpness (<40.0) for reliable biometric matching."
                ),
                "landmarks": f.get("landmarks", []),
            }
            face_records.append(rec)

            # 4. Bystander Face Blurring (Gaussian + Mosaic Pixelation)
            if blur_bystanders and crop_w > 0 and crop_h > 0:
                roi = redacted_img[y1:y2, x1:x2]
                if roi.size > 0:
                    # Adaptive kernel size
                    k_size = 2 * (max(crop_w, crop_h) // 6) + 1
                    k_size = max(15, min(99, k_size))
                    blurred_roi = cv2.GaussianBlur(roi, (k_size, k_size), 25)

                    # 8x8 block mosaic pixelation to prevent unblurring
                    mosaic_w = max(4, crop_w // 8)
                    mosaic_h = max(4, crop_h // 8)
                    small = cv2.resize(blurred_roi, (mosaic_w, mosaic_h), interpolation=cv2.INTER_LINEAR)
                    pixelated = cv2.resize(small, (crop_w, crop_h), interpolation=cv2.INTER_NEAREST)

                    redacted_img[y1:y2, x1:x2] = pixelated

        # Encode redacted image to Base64
        _, buffer = cv2.imencode(".jpg", redacted_img, [cv2.IMWRITE_JPEG_QUALITY, 85])
        redacted_base64 = base64.b64encode(buffer).decode("utf-8")

        return {
            "dimensions": (width, height),
            "laplacian_sharpness": laplacian_sharpness,
            "quality_grade": quality_grade,
            "quality_gate_passed": (laplacian_sharpness >= 40.0),
            "detector_mode": detector_mode,
            "faces_detected": len(face_records),
            "redaction_warning": (
                None if detector_mode == "YUNET_ONNX"
                else "The YuNet model is unavailable. The skin-tone fallback misses faces, so check the image before sharing it."
            ),
            "bystanders_blurred": blur_bystanders,
            "faces": face_records,
            "processed_image_b64": redacted_base64,
            "redacted_image_b64": redacted_base64,
            "redacted_image_base64": f"data:image/jpeg;base64,{redacted_base64}",
        }

    def _detect_faces_raw(
        self, img: np.ndarray, min_confidence: float = 0.75
    ) -> Tuple[List[Dict[str, Any]], str]:
        """Runs YuNet ONNX detector if present, or falls back to contour skin-tone detection."""
        height, width = img.shape[:2]

        if self.yunet_model_path.exists():
            try:
                detector = cv2.FaceDetectorYN.create(
                    str(self.yunet_model_path),
                    "",
                    (width, height),
                    score_threshold=min_confidence,
                    nms_threshold=0.3,
                    top_k=500,
                )
                _, detected = detector.detect(img)
                faces = []
                if detected is not None:
                    for d in detected:
                        x, y, w, h = d[0:4]
                        conf = d[14]
                        # 5 landmarks: right eye, left eye, nose, right mouth, left mouth
                        landmarks = [[float(d[4 + 2*i]), float(d[5 + 2*i])] for i in range(5)]
                        faces.append({
                            "bbox": [float(x), float(y), float(w), float(h)],
                            "confidence": float(conf),
                            "landmarks": landmarks,
                            "raw": d,
                        })
                return faces, "YUNET_ONNX"
            except Exception as e:
                logger.warning(f"YuNet ONNX detector execution failed: {e}; using fallback")

        # Fallback skin-tone & contour detector when ONNX is absent
        faces = self._detect_faces_fallback(img)
        return faces, "SKIN_TONE_FALLBACK"

    def _detect_faces_fallback(self, img: np.ndarray) -> List[Dict[str, Any]]:
        """Lightweight color/contour fallback face detector for offline environments."""
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        # Skin color range in HSV
        lower_skin = np.array([0, 20, 70], dtype=np.uint8)
        upper_skin = np.array([20, 255, 255], dtype=np.uint8)
        mask = cv2.inRange(hsv, lower_skin, upper_skin)

        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        faces = []
        h, w = img.shape[:2]
        min_area = (w * h) * 0.005  # At least 0.5% of image

        for c in contours:
            area = cv2.contourArea(c)
            if area > min_area:
                x, y, cw, ch = cv2.boundingRect(c)
                aspect = float(cw) / float(ch)
                # Face aspect ratio roughly 0.6 to 1.4
                if 0.5 <= aspect <= 1.5:
                    faces.append({
                        "bbox": [float(x), float(y), float(cw), float(ch)],
                        "confidence": 0.80,
                        "landmarks": [],
                    })
        return faces[:10]

    def extract_face_embedding(self, image_bytes: bytes, bbox: Optional[List[int]] = None) -> np.ndarray:
        """Returns the 128-D L2-normalised SFace embedding of the one face in an image.

        Raises ValueError unless exactly one face is found (or one matches `bbox`), and
        RuntimeError if the models are missing. There is no approximate fallback: comparing
        anything but SFace embeddings against the SFace threshold would produce false matches.
        """
        if not (self.yunet_model_path.exists() and self.sface_model_path.exists()):
            raise RuntimeError("Face models are missing from data/models, so faces cannot be compared.")

        img = decode_image(image_bytes)
        faces, mode = self._detect_faces_raw(img)
        if mode != "YUNET_ONNX":
            raise RuntimeError("Face detection is unavailable, so faces cannot be compared.")
        if bbox is not None:
            faces = [f for f in faces if _overlap(f["bbox"], bbox) >= 0.5]
        if not faces:
            raise ValueError("No face was detected in the image or selected area.")
        if len(faces) > 1:
            raise ValueError(f"{len(faces)} faces were detected. Select one with bbox or crop the image.")

        with self._sface_lock:
            if self._sface_recognizer is None:
                self._sface_recognizer = cv2.FaceRecognizerSF.create(str(self.sface_model_path), "")
            aligned = self._sface_recognizer.alignCrop(img, faces[0]["raw"])
            emb = self._sface_recognizer.feature(aligned).flatten().astype(np.float32)
        norm = float(np.linalg.norm(emb))
        if norm < 1e-6:
            raise ValueError("No usable face features could be extracted.")
        return emb / norm

    @staticmethod
    def cosine_similarity(emb1: np.ndarray, emb2: np.ndarray) -> float:
        """Computes cosine similarity between two 128-D embeddings."""
        norm1 = np.linalg.norm(emb1)
        norm2 = np.linalg.norm(emb2)
        if norm1 < 1e-6 or norm2 < 1e-6:
            return 0.0
        return float(np.dot(emb1, emb2) / (norm1 * norm2))


# Singleton
vision_engine = VisionEngine()

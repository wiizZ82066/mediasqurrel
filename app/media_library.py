"""Local cover analysis and legacy folder names used by the directory picker."""
import os
import re
from typing import Optional
import threading

from . import config

# 跳过的目录（非存档内容）
_SKIP_DIRS = {
    ".git", ".ab-profile", "app", "frontend", "scripts_manifest",
    "app_data", "node_modules", "__pycache__", ".venv", ".idea", ".vscode",
    ".npm-cache", ".agent-browser",
}

_DATE_RE = re.compile(r"^\d{2,4}-\d{1,2}-\d{1,2}")

def _is_date_dir(name: str) -> bool:
    return bool(_DATE_RE.match(name))


_FACE_DETECTOR = None
_FACE_LOCK = threading.RLock()


def _get_face_detector():
    with _FACE_LOCK:
        return _load_face_detector()


def _load_face_detector():
    """惰性加载 YuNet 人脸检测器（OpenCV 5.x FaceDetectorYN，模型 232KB 本地）。

    模型查找: config.FACE_MODEL_PATH（随包资源）→ 用户数据目录（手动放置）。
    """
    global _FACE_DETECTOR
    if _FACE_DETECTOR is None:
        try:
            from .image_processing import cv2
            candidates = [
                getattr(config, "FACE_MODEL_PATH", ""),
                os.path.join(config.DATA_DIR, "models", "face_detection_yunet.onnx"),
            ]
            for model in candidates:
                if model and os.path.isfile(model):
                    _FACE_DETECTOR = cv2.FaceDetectorYN.create(
                        model, "", (320, 320), score_threshold=0.45,
                    )
                    break
            else:
                _FACE_DETECTOR = False  # 无模型，退化为纯清晰度算法
        except Exception:
            _FACE_DETECTOR = False
    return _FACE_DETECTOR or None


def _detect_face(img_bgr, detector) -> tuple[float, Optional[dict]]:
    """在 BGR 图上检测最大人脸，返回 (人脸面积占比, 人脸中心或None)。"""
    h, w = img_bgr.shape[:2]
    with _FACE_LOCK:
        detector.setInputSize((w, h))
        _, faces = detector.detect(img_bgr)
    if faces is None or len(faces) == 0:
        return 0.0, None
    # faces 每行: x,y,w,h, 5个关键点x/y…, score(末列)；取置信度最高的
    best = max(faces, key=lambda f: float(f[-1]))
    x, y, fw, fh = [float(v) for v in best[:4]]
    return (fw * fh) / (w * h), {
        "x": round((x + fw / 2) / w, 3),
        "y": round((y + fh / 2) / h, 3),
    }

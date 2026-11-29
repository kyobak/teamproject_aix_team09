"""D2: 우리 영상으로 파인튜닝한 YOLO 검출기 (#13). 색은 YOLO 클래스(ped_red·ped_green·ped_off)로 정한다.

D1(yolo.py)과 다른 점
- 모델이 보행 신호 색까지 구분하므로 signal_color.py(3칸 HSV 판정)를 쓰지 않는다. 안전 파일은 수정하지 않는다.
- 학습·평가와 같은 조건으로 화면 전체를 입력 크기 960 으로 넣는다 (docs/d2.md).
- pos_check: 라벨 기준상 ped_red 는 위 칸, ped_green 은 아래 칸이 켜진 박스에만 붙였다(docs/labeling-guide.md).
  클래스 자체가 "켜진 위치와 색이 맞음"을 뜻하므로 red·green 은 True, off 는 False (scene-state 규칙 4).
후보 고르기(가장 큰 후보, 비슷한 크기끼리 색이 다르면 unknown, 2.5초 대상 유지)는 D1 과 같은 규칙이다.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from walkaid.logic.detector.base import Detector
from walkaid.logic.scene_state import SceneState, SignalInfo

_ROOT = Path(__file__).resolve().parents[3]
_DEFAULTS = {
    "weights": "models/d2_v1.pt",
    "conf": 0.25,
    "imgsz": 960,
    "device": "cpu",
}
_COLORS = {"ped_red": "red", "ped_green": "green", "ped_off": "off"}


def _load_model(path: Path):
    if not path.is_file():
        raise FileNotFoundError(f"D2 모델이 없습니다: {path}. docs/d2.md 대로 드라이브 models/d2_v1.pt 를 받아 두세요.")
    try:
        from ultralytics import YOLO
    except ImportError as error:
        raise RuntimeError("D2는 python -m pip install -r requirements-yolo.txt로 설치하세요.") from error
    return YOLO(str(path))


@dataclass
class _Candidate:
    box: tuple[int, int, int, int]
    signal: SignalInfo

    @property
    def area(self) -> int:
        return self.box[2] * self.box[3]


class YOLOD2Detector(Detector):
    """보행 신호 후보를 고르며 모호한 후보나 갑작스러운 대상 변경은 unknown."""

    def __init__(self, config: dict, *, model=None) -> None:
        self.config = config
        self.p = {**_DEFAULTS, **(config.get("d2", {}) or {})}
        if not 0 < self.p["conf"] <= 1:
            raise ValueError("D2 conf는 0보다 크고 1 이하여야 합니다.")
        if not isinstance(self.p["imgsz"], int) or self.p["imgsz"] <= 0:
            raise ValueError("D2 imgsz는 양의 정수여야 합니다.")
        path = Path(self.p["weights"])
        self.model = model if model is not None else _load_model(path if path.is_absolute() else _ROOT / path)
        names = self.model.names
        items = names.items() if isinstance(names, dict) else enumerate(names)
        self.colors = {int(key): _COLORS[value] for key, value in items if value in _COLORS}
        if sorted(self.colors.values()) != sorted(_COLORS.values()):
            raise ValueError("D2에는 ped_red·ped_green·ped_off 클래스가 있는 팀 학습 모델이 필요합니다.")
        self.last_box: tuple[int, int, int, int] | None = None
        self._target: tuple[int, int, int, int] | None = None
        self._last_seen = -math.inf

    def detect(self, image: np.ndarray, ts: float) -> SceneState:
        self.last_box = None
        if (
            image is None
            or image.ndim != 3
            or image.shape[2] != 3
            or image.dtype != np.uint8
            or image.size == 0
            or float(image.mean()) < 2.0
        ):
            self._target = None
            return SceneState(ts=ts, frame_ok=False)
        height, width = image.shape[:2]
        results = self.model.predict(
            source=image,
            classes=sorted(self.colors),
            conf=self.p["conf"],
            imgsz=self.p["imgsz"],
            device=self.p["device"],
            verbose=False,
            save=False,
        )
        if not results or results[0].boxes is None:
            return SceneState(ts=ts)
        boxes = results[0].boxes
        candidates = []
        for coords, score, cls in zip(
            boxes.xyxy.cpu().numpy(), boxes.conf.cpu().numpy(), boxes.cls.cpu().numpy(), strict=True
        ):
            if not np.isfinite([*coords, score, cls]).all() or int(cls) not in self.colors or score < self.p["conf"]:
                continue
            left, top = max(0, math.floor(coords[0])), max(0, math.floor(coords[1]))
            right, bottom = min(width, math.ceil(coords[2])), min(height, math.ceil(coords[3]))
            w, h = right - left, bottom - top
            # 너무 작거나 세로보다 가로가 긴 박스는 보행 신호 몸체가 아니다 (라벨 기준 세로/가로 1.6~2.4).
            if min(w, h) < 8 or h < w:
                continue
            color = self.colors[int(cls)]
            signal = SignalInfo(present=True, color=color, conf=round(float(score), 3), pos_check=color != "off")
            candidates.append(_Candidate((left, top, w, h), signal))
        if not candidates:
            return SceneState(ts=ts)
        if self._target is not None and 0 <= ts - self._last_seen <= 2.5:
            x, y, w, h = self._target
            # 이전 몸체 폭의 0.6배 안에서만 재검출: 빨강 뒤 옆 초록 신호로 튀는 것 억제 (D1 과 같음).
            candidates = [
                c
                for c in candidates
                if math.hypot(c.box[0] + c.box[2] / 2 - x - w / 2, c.box[1] + c.box[3] / 2 - y - h / 2) <= 0.6 * w
            ]
            if not candidates:
                return SceneState(ts=ts, signal=SignalInfo(present=True))
        best = max(candidates, key=lambda candidate: candidate.area)
        strong = [c for c in candidates if c.area >= best.area * 0.75]
        if len({c.signal.color for c in strong}) > 1:
            return SceneState(ts=ts, signal=SignalInfo(present=True))
        self.last_box = best.box
        self._target, self._last_seen = best.box, ts
        return SceneState(ts=ts, signal=best.signal)

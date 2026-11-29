"""D2 연결과 실패 경로는 합성 프레임·모의 YOLO로 검증한다. 가중치·네트워크 불필요 (D1 테스트와 같은 방식)."""

import builtins
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from tools.make_sample_video import make
from walkaid.io.config import load_config
from walkaid.logic.detector import make_detector, yolo_d2
from walkaid.logic.signal_fsm import SignalFSM, State
from walkaid.main import run

RED, GREEN, OFF, CAR = 0, 1, 2, 3


class Tensor:
    def __init__(self, values):
        self.values = np.asarray(values, dtype=np.float32)

    def cpu(self):
        return self

    def numpy(self):
        return self.values


class Model:
    names = {0: "ped_red", 1: "ped_green", 2: "ped_off", 3: "car_signal", 4: "paving_line", 5: "paving_dot"}

    def __init__(self, rows=()):
        self.rows = rows
        self.calls = []

    def predict(self, **kwargs):
        self.calls.append(kwargs)
        data = np.asarray(self.rows, dtype=np.float32).reshape(-1, 6)
        boxes = SimpleNamespace(xyxy=Tensor(data[:, :4]), conf=Tensor(data[:, 4]), cls=Tensor(data[:, 5]))
        return [SimpleNamespace(boxes=boxes)]


def image():
    """색은 모델 클래스가 정하므로 프레임 내용은 쓰지 않는다 (밝기 검사만 통과하면 됨)."""
    return np.full((360, 240, 3), 180, dtype=np.uint8)


def detector(rows=(), config=None):
    model = Model(rows)
    return yolo_d2.YOLOD2Detector(config or load_config(), model=model), model


@pytest.mark.parametrize(
    ("cls", "color", "pos_check"), [(RED, "red", True), (GREEN, "green", True), (OFF, "off", False)]
)
def test_color_comes_from_yolo_class(cls, color, pos_check):
    d2, model = detector([(50, 30, 80, 90, 0.87, cls)])
    scene = d2.detect(image(), 12.5)
    assert scene.ts == 12.5
    assert scene.signal.present and scene.signal.color == color
    assert scene.signal.pos_check is pos_check  # scene-state 규칙 4: off 는 항상 False
    assert scene.signal.conf == pytest.approx(0.87, abs=1e-3)
    assert d2.last_box == (50, 30, 30, 60)
    call = model.calls[0]
    assert call["source"].shape == (360, 240, 3)  # 학습·평가와 같이 화면 전체
    assert call["classes"] == [RED, GREEN, OFF]  # 차량 신호·점자블록은 요청하지 않는다
    assert call["conf"] == 0.25 and call["imgsz"] == 960 and call["device"] == "cpu"
    assert call["save"] is False


@pytest.mark.parametrize(
    "row",
    [
        (50, 30, 80, 90, 0.1, RED),  # 낮은 확신도
        (50, 30, 80, 90, 0.9, CAR),  # 차량 신호는 보행 신호가 아니다
        (50, 30, 80, 90, 0.9, 5),  # 점자블록
        (10, 10, 170, 40, 0.9, GREEN),  # 가로가 긴 박스
        (50, 30, 55, 46, 0.9, GREEN),  # 너무 작음
        (500, 30, 530, 126, 0.9, GREEN),  # 화면 밖
        (80, 90, 50, 30, 0.9, GREEN),  # 뒤집힌 박스
        (float("nan"), 30, 80, 90, 0.9, GREEN),
    ],
)
def test_rejected_proposals_do_not_become_a_signal(row):
    scene = detector([row])[0].detect(image(), 0)
    assert not scene.signal.present
    assert scene.signal.color == "unknown" and not scene.signal.pos_check


def test_red_and_green_of_similar_size_remain_unknown():
    d2, _ = detector([(20, 30, 50, 90, 0.9, RED), (150, 30, 180, 90, 0.9, GREEN)])
    scene = d2.detect(image(), 0)
    assert scene.signal.present and scene.signal.color == "unknown" and not scene.signal.pos_check
    assert d2.last_box is None


def test_largest_body_is_selected_when_smaller_candidate_is_not_comparable():
    d2, _ = detector([(20, 30, 50, 90, 0.9, RED), (120, 30, 165, 120, 0.9, GREEN)])
    scene = d2.detect(image(), 0)
    assert d2.last_box == (120, 30, 45, 90)
    assert scene.signal.color == "green"


def test_switching_to_a_distant_green_does_not_arm_cross():
    """빨강을 보다가 옆의 다른 신호등 초록으로 대상이 튀어도 CROSS 가 나오지 않는다."""
    config = load_config()
    d2, model = detector(config=config)
    fsm = SignalFSM(config)
    states = []
    for index in range(18):
        red = index < 3
        x = 20 if red else 150
        model.rows = [(x, 30, x + 30, 90, 0.9, RED if red else GREEN)]
        scene = d2.detect(image(), index * 0.2)
        states.append(fsm.update(scene))
    assert State.WAIT in states
    assert State.CROSS not in states
    assert scene.signal.color == "green"


def test_same_signal_turning_green_reaches_cross():
    config = load_config()
    d2, model = detector(config=config)
    fsm = SignalFSM(config)
    states = []
    for index in range(30):
        model.rows = [(50, 30, 80, 90, 0.9, RED if index < 10 else GREEN)]
        states.append(fsm.update(d2.detect(image(), index * 0.2)))
    assert State.WAIT in states and states[-1] == State.CROSS


@pytest.mark.parametrize(
    "frame",
    [
        None,
        np.zeros((10, 10, 3), dtype=np.uint8),
        np.zeros((0, 0, 3), dtype=np.uint8),
        np.ones((10, 10), dtype=np.uint8),
        np.ones((10, 10, 4), dtype=np.uint8),
    ],
)
def test_unusable_frame_is_not_sent_to_model(frame):
    d2, model = detector()
    scene = d2.detect(frame, 0)
    assert not scene.frame_ok and not scene.signal.present
    assert model.calls == []


def test_no_detection_clears_the_last_display_box():
    d2, model = detector([(50, 30, 80, 90, 0.9, RED)])
    d2.detect(image(), 0)
    assert d2.last_box is not None
    model.rows = []
    assert not d2.detect(image(), 0.2).signal.present
    assert d2.last_box is None


def test_config_overrides_defaults():
    config = {**load_config(), "d2": {"conf": 0.5, "imgsz": 640}}
    d2, model = detector([(50, 30, 80, 90, 0.4, RED)], config)
    assert not d2.detect(image(), 0).signal.present
    assert model.calls[0]["conf"] == 0.5 and model.calls[0]["imgsz"] == 640


@pytest.mark.parametrize("bad", [{"conf": 0}, {"conf": 1.5}, {"imgsz": 0}, {"imgsz": 960.0}])
def test_invalid_config_is_rejected(bad):
    with pytest.raises(ValueError, match="D2"):
        detector(config={**load_config(), "d2": bad})


def test_factory_and_main_pipeline_accept_d2(tmp_path: Path, monkeypatch):
    model = Model()
    monkeypatch.setattr(yolo_d2, "_load_model", lambda path: model)
    assert isinstance(make_detector("d2", load_config()), yolo_d2.YOLOD2Detector)
    assert run(str(make(tmp_path / "sample.mp4")), detector_name="d2") == ["신호등이 보이지 않습니다"]
    assert model.calls


def test_unknown_detector_name_is_rejected():
    with pytest.raises(ValueError, match="d9"):
        make_detector("d9", load_config())


def test_missing_model_fails_before_attempting_download(tmp_path: Path):
    with pytest.raises(FileNotFoundError, match="D2 모델"):
        yolo_d2._load_model(tmp_path / "missing.pt")


def test_missing_optional_package_explains_installation(tmp_path: Path, monkeypatch):
    weights = tmp_path / "weights.pt"
    weights.write_bytes(b"not-used")
    original = builtins.__import__

    def without_ultralytics(name, *args, **kwargs):
        if name == "ultralytics":
            raise ImportError("not installed")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_ultralytics)
    with pytest.raises(RuntimeError, match="requirements-yolo"):
        yolo_d2._load_model(weights)


def test_coco_model_is_rejected():
    model = Model()
    model.names = {9: "traffic light"}
    with pytest.raises(ValueError, match="ped_red"):
        yolo_d2.YOLOD2Detector(load_config(), model=model)
